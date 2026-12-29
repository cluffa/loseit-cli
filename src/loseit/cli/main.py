"""LoseIt CLI entry point.

Agent-first: output is JSON whenever stdout is not a terminal (or with
--json / LOSEIT_OUTPUT=json), errors are JSON on stderr with distinct exit
codes, and every write returns the day's updated totals so no follow-up
call is needed.
"""
from __future__ import annotations

import functools
import json
import os
import sys

import click
import httpx

from loseit import __version__

# Exit codes
EXIT_ERROR, EXIT_USAGE, EXIT_AUTH, EXIT_NOT_FOUND, EXIT_REJECTED, EXIT_NETWORK = 1, 2, 3, 4, 5, 6

AGENT_HELP = """\
LoseIt CLI — calorie tracking from the terminal.

\b
Quick reference (JSON output when piped; dates: today|yesterday|tomorrow|±N|YYYY-MM-DD):
  loseit status                         today's budget, eaten, remaining, macros
  loseit summary [--date D]             day's entries (with entry ids) + totals
  loseit log "ITEM" ["ITEM"...] [--date D]   log foods; returns entries + day totals
      ITEM = "[meal:] [amount][unit] food [~CAL cal]", e.g. "lunch: 150g chicken breast",
      "2 eggs", "bagel" (no amount = what you logged last time), a food id (prefix ok),
      or "1 can cola ~140cal" (picks the match closest to 140 cal)
      meals: breakfast, lunch, dinner, snacks (auto-slotted by time of day), or
      a snack slot: early-snacks, morning-snacks, afternoon-snacks, late-snacks
      (space and singular forms like "afternoon snacks" / "afternoon snack" work too)
  loseit edit ENTRY [--amount N --unit U | --servings N] [--meal M] [--move-to D]
                    [--food "FOOD"]        --food swaps the food, keeping meal and amount
  loseit delete ENTRY... | --all [--meal M]   [--date D]
  loseit copy --from D [--meal M] [--date D2] [--to-meal M2]   copy a meal/day
  loseit recent [QUERY]                 your foods, most recent first
  loseit search QUERY [--live]          foods with default serving + calories
                                        (local snapshot first; --live merges the live database)
  loseit food ID                        a food's serving sizes and nutrition
  loseit food-backup ID                 dump a food's full object to ~/.config/loseit/food-backups/
  loseit food-edit ID --set protein_g=0 [--add-serving "1 Fluid ounce"]
                                        edit a food's nutrients/servings (backs up first;
                                        writes through the mobile sync API)
  loseit food-restore FILE              write a food backup back (backs up current state first)
  loseit recipes [QUERY] [--all]        your recipes, current versions (--all: every version)
  loseit recipe REF [--all]             one recipe: ingredients, instructions, nutrition
  loseit recipe-create NAME --servings N [--instructions "..."] [--icon ICON | --no-icon]
                    "INGREDIENT"...     create a recipe; ingredients are log-style items;
                                        an icon is auto-picked from the name unless told otherwise
  loseit recipe-delete REF              delete a recipe (REF = name or recipe id prefix)
  loseit recipe-icon REF [ICON]         set a recipe's icon; without ICON, auto-pick from its name
  loseit icons [QUERY]                  the icon vocabulary (fuzzy-filtered by QUERY)
  loseit weight [--days N]              weigh-ins; --set LB [--date D] records one,
                                        --delete [--date D] removes one
  loseit barcode CODE                   look up a food by barcode/UPC (live database)
  loseit nl "TEXT"                      parse free text into foods ('2 eggs and a cup of milk')
  loseit skill [install]                agent skill (SKILL.md) for AI assistants
  loseit completion [zsh|bash|fish]     tab completion: eval "$(loseit completion zsh)"
Foods resolve from your recent foods first, then search. Ids from recent or
search output work as 8-char prefixes. Count units (can, bottle, slice, each)
fall back to the food's own serving unit; results carry "notes" when that or a
calorie mismatch happens, and "alternatives" (with calories) to switch to via
edit --food. ENTRY is an entry id (unique prefix ok) or the food's name.
"""


def json_mode(flag: bool = False) -> bool:
    env = os.environ.get("LOSEIT_OUTPUT", "").lower()
    if flag or env == "json":
        return True
    if env == "human":
        return False
    return not sys.stdout.isatty()


def emit(data, as_json: bool, human) -> None:
    if json_mode(as_json):
        click.echo(json.dumps(data, indent=2, default=str))
    else:
        human(data)


def fail(message: str, code: int, kind: str, as_json: bool = False) -> None:
    if json_mode(as_json):
        click.echo(json.dumps({"error": {"type": kind, "message": message}}), err=True)
    else:
        click.echo(f"Error: {message}", err=True)
    raise SystemExit(code)


def cli_error_handler(func):
    """Map exceptions to clear messages and exit codes."""
    @functools.wraps(func)
    def wrapper(*args, **kwargs):
        from loseit.client.api import LoseItAuthError, LoseItError, PartialLogError
        as_json = kwargs.get("as_json", False)
        try:
            return func(*args, **kwargs)
        except PartialLogError as e:
            if json_mode(as_json):
                click.echo(json.dumps({"logged": e.logged, "error": {
                    "type": "partial", "message": str(e), "failed_input": e.failed_input}}, indent=2))
            else:
                for x in e.logged:
                    click.echo(f"✓ {x['amount']:g} {x['unit']} {x['name']} → {_where(x)} ({x['entry_id'][:8]})")
                click.echo(f"Error: {e}", err=True)
            raise SystemExit(EXIT_ERROR)
        except LoseItAuthError as e:
            fail(str(e), EXIT_AUTH, "auth", as_json)
        except LoseItError as e:
            fail(str(e), EXIT_REJECTED, "rejected", as_json)
        except (KeyError, IndexError) as e:
            # Subclasses of LookupError, but from this codebase they mean
            # an internal bug (a result dict read with the wrong key),
            # not a missing food — never disguise one as "not found",
            # especially after a write has already landed.
            fail(f"Internal error: {type(e).__name__}: {e}", EXIT_ERROR, "error", as_json)
        except LookupError as e:
            fail(str(e.args[0] if e.args else e), EXIT_NOT_FOUND, "not_found", as_json)
        except ValueError as e:
            fail(str(e), EXIT_USAGE, "invalid", as_json)
        except RuntimeError as e:
            if "Not authenticated" in str(e):
                fail(str(e), EXIT_AUTH, "auth", as_json)
            fail(str(e), EXIT_ERROR, "error", as_json)
        except httpx.HTTPStatusError as e:
            if e.response.status_code in (401, 403):
                fail("Session expired. Run 'loseit login' (or 'loseit login --password' on a "
                 "headless machine) to re-authenticate.", EXIT_AUTH, "auth", as_json)
            fail(f"LoseIt API error (HTTP {e.response.status_code})", EXIT_ERROR, "http", as_json)
        except httpx.RequestError as e:
            fail(f"Connection error: {e}", EXIT_NETWORK, "network", as_json)
    return wrapper


def json_option(f):
    return click.option("--json", "as_json", is_flag=True,
                        help="JSON output (default when stdout is not a terminal)")(f)


# ──────────────────────────────────────────────
# Shell completion (offline: reads the local recent-foods index only)
# ──────────────────────────────────────────────

def _recent_data() -> dict:
    try:
        from loseit.client.recent import RecentFoods
        return RecentFoods.completion_data()
    except Exception:
        return {"foods": {}}


def _matching(values, incomplete: str):
    from click.shell_completion import CompletionItem
    inc = incomplete.lower()
    seen, out = set(), []
    for value, help_text in values:
        if value.lower() not in seen and (value.lower().startswith(inc) or (inc and inc in value.lower())):
            seen.add(value.lower())
            out.append(CompletionItem(value, help=help_text))
    return out


def complete_food(ctx, param, incomplete):
    """Recent food names, most recently eaten first."""
    foods = _recent_data().get("foods", {}).values()
    ranked = sorted(foods, key=lambda f: max((e["date"] for e in f["entries"].values()), default=""),
                    reverse=True)
    values = []
    for f in ranked:
        last = max(f["entries"].values(), key=lambda e: e["date"])
        values.append((f["name"].strip(), f"{last['amount']:g} {last['unit']}, {last['calories']:g} cal"))
    return _matching(values, incomplete)


def complete_entry(ctx, param, incomplete):
    """Food names logged on --date (from the local index, as of the last fetch)."""
    try:
        day = _date(ctx.params.get("target_date")).isoformat()
    except ValueError:
        return []
    values = []
    for f in _recent_data().get("foods", {}).values():
        for e in f["entries"].values():
            if e["date"] == day:
                values.append((f["name"].strip(), f"{e['meal']}, {e['amount']:g} {e['unit']}"))
    return _matching(values, incomplete)


def complete_date(ctx, param, incomplete):
    from datetime import date, timedelta
    today = date.today()
    values = [("today", ""), ("yesterday", ""), ("tomorrow", "")]
    values += [((today - timedelta(days=n)).isoformat(), "") for n in range(2, 8)]
    return _matching(values, incomplete)


def date_option(f):
    return click.option("--date", "target_date", default=None, shell_complete=complete_date,
                        help="today, yesterday, tomorrow, ±N or YYYY-MM-DD [default: today]")(f)


def _date(value):
    from loseit.client.parse import parse_date
    return parse_date(value)


SNACK_SLOT_MEALS = [f"{slot}-snacks" for slot in ("early", "morning", "afternoon", "late")]


class MealParamType(click.ParamType):
    name = "meal"
    choices = ["breakfast", "lunch", "dinner", "snacks", *SNACK_SLOT_MEALS]

    def convert(self, value, param, ctx):
        if value is None:
            return None
        from loseit.client.parse import normalize_meal
        canonical = normalize_meal(value)
        if canonical is not None:
            return canonical
        self.fail(
            f"{value!r} is not one of {', '.join(self.choices)} "
            "(space and singular snack forms also accepted).",
            param, ctx,
        )

    def shell_complete(self, ctx, param, incomplete):
        from click.shell_completion import CompletionItem
        inc = incomplete.lower()
        return [CompletionItem(c) for c in self.choices if c.startswith(inc)]


MEAL_CHOICE = MealParamType()


def _meal(value):
    if value is None:
        return None
    from loseit.client.parse import normalize_meal
    return normalize_meal(value) or value.lower()


def _where(e: dict) -> str:
    """An entry's meal for display: "lunch", "morning-snacks", ..., marked if pending."""
    where = f"{e['snack_slot']}-snacks" if e.get("snack_slot") else e["meal"]
    return f"{where}, pending" if e.get("pending") else where


@click.group(help=AGENT_HELP)
@click.version_option(version=__version__)
def main():
    pass


# ──────────────────────────────────────────────
# Auth
# ──────────────────────────────────────────────

@main.command()
@click.option("--browser", type=click.Choice(["chrome", "brave", "edge", "firefox", "safari"]),
              default=None,
              help="Import cookies from this browser instead of opening a login window "
                   "(macOS: needs Full Disk Access)")
@click.option("--export", "do_export", is_flag=True,
              help="Print the saved session as one line (for LOSEIT_SESSION on another machine)")
@click.option("--import", "import_blob", default=None, metavar="STRING",
              help="Save a session from an --export string ('-' reads stdin)")
@click.option("--password", "use_password", is_flag=True,
              help="Log in headlessly with email and password from LOSEIT_EMAIL / "
                   "LOSEIT_PASSWORD (prompts when missing and a terminal is attached)")
@click.option("--cookies", "cookie_file", default=None, metavar="FILE",
              help="Save a session from www.loseit.com cookies exported from a logged-in "
                   "browser: JSON, cookies.txt or a Cookie header ('-' reads stdin)")
def login(browser: str | None, do_export: bool, import_blob: str | None,
          use_password: bool, cookie_file: str | None):
    """Log in with email and password (the mobile API session).

    The session is cached for its ~14-day life; later commands re-login
    from LOSEIT_EMAIL / LOSEIT_PASSWORD or ~/.config/loseit/credentials.env
    only when it has expired. --export/--import still handle the legacy
    web-service session format for compatibility.
    """
    from loseit.client.mobile import LoseItError, MobileClient
    from loseit.client.session import Session, SessionStore

    if do_export:
        session = SessionStore.load()
        if not session or not session.is_valid():
            fail("Not logged in. Run 'loseit login' first.", EXIT_AUTH, "auth")
        click.echo(session.export())
        return

    if import_blob:
        if import_blob == "-":
            import_blob = click.get_text_stream("stdin").read()
        try:
            session = Session.from_export(import_blob)
        except ValueError as e:
            fail(str(e), EXIT_USAGE, "invalid")
        if not session.is_valid():
            fail("Imported session is missing a token or user ID.", EXIT_USAGE, "invalid")
        SessionStore.save(session)
        click.echo(f"Imported session for {session.username} (ID: {session.user_id})")
        return

    if cookie_file or browser:
        fail("Browser/cookie login belonged to the retired LoseIt web service. "
             "Use 'loseit login --password' instead.", EXIT_AUTH, "auth")

    try:
        if use_password:
            interactive = sys.stdin.isatty()
            email = os.environ.get("LOSEIT_EMAIL") or (
                click.prompt("LoseIt email", err=True) if interactive else "")
            password = os.environ.get("LOSEIT_PASSWORD") or (
                click.prompt("LoseIt password", hide_input=True, err=True) if interactive else "")
            if not (email and password):
                fail("Set LOSEIT_EMAIL and LOSEIT_PASSWORD (or run in a terminal to be prompted).",
                     EXIT_USAGE, "invalid")
            session = MobileClient().login(email, password)
        else:
            client = MobileClient()
            if client.has_auth():
                session = client.session()
            else:
                session = client.login()
        click.echo(f"Logged in as {session.username} (ID: {session.user_id})")
    except LoseItError as e:
        fail(str(e), EXIT_AUTH, "auth")
    except (RuntimeError, ValueError) as e:
        fail(str(e), EXIT_AUTH, "auth")


@main.command()
@click.argument("shell", type=click.Choice(["zsh", "bash", "fish"]), default="zsh")
def completion(shell: str):
    """Print the shell completion script. Add to your shell config:

    \b
      zsh:  eval "$(loseit completion zsh)"      (~/.zshrc)
      bash: eval "$(loseit completion bash)"     (~/.bashrc)
      fish: loseit completion fish | source      (~/.config/fish/config.fish)
    """
    from click.shell_completion import get_completion_class

    script = get_completion_class(shell)(main, {}, "loseit", "_LOSEIT_COMPLETE").source()
    if shell == "zsh":
        # compdef needs zsh's completion system; load it if .zshrc didn't
        script = "(( $+functions[compdef] )) || { autoload -Uz compinit && compinit; }\n" + script
    click.echo(script)


# ──────────────────────────────────────────────
# Agent skill
# ──────────────────────────────────────────────

SKILL_DIRS = {"claude": "~/.claude/skills", "codex": "~/.codex/skills", "agents": "~/.agents/skills"}


def skill_text() -> str:
    from importlib.resources import files
    return files("loseit").joinpath("skill", "SKILL.md").read_text()


@main.group(invoke_without_command=True)
@click.pass_context
def skill(ctx):
    """Print the agent skill (SKILL.md) for using this CLI; see 'skill install'."""
    if ctx.invoked_subcommand is None:
        click.echo(skill_text(), nl=False)


@skill.command("install")
@click.option("--agent", type=click.Choice(list(SKILL_DIRS)), default="claude", show_default=True,
              help="Install into this agent's user skills directory")
@click.option("--dir", "skills_dir", default=None, type=click.Path(file_okay=False),
              help="Skills directory to install into instead (e.g. .claude/skills for one project)")
def skill_install(agent: str, skills_dir: str | None):
    """Install the skill as <skills dir>/loseit/SKILL.md (overwrites an older copy)."""
    from pathlib import Path

    target = Path(skills_dir or SKILL_DIRS[agent]).expanduser() / "loseit" / "SKILL.md"
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(skill_text())
    click.echo(f"Installed loseit skill: {target}")


# ──────────────────────────────────────────────
# Reading
# ──────────────────────────────────────────────

@main.command()
@date_option
@json_option
@cli_error_handler
def status(target_date: str | None, as_json: bool):
    """Calorie budget, eaten, remaining and macros for a day."""
    from loseit.client.api import LoseItAPI
    from loseit.cli.formatting import print_status

    summary = LoseItAPI().get_daily_summary(_date(target_date))
    data = {k: v for k, v in summary.items() if k not in ("foods", "exercises")}
    emit(data, as_json, lambda d: print_status(summary))


@main.command()
@date_option
@json_option
@cli_error_handler
def summary(target_date: str | None, as_json: bool):
    """A day's food entries (with entry ids) and totals."""
    from loseit.client.api import LoseItAPI
    from loseit.cli.formatting import print_status, print_table

    result = LoseItAPI().get_daily_summary(_date(target_date))

    def human(r):
        print_table(["Entry", "Meal", "Food", "Amount", "Cal"],
                    [[f["entry_id"][:8], _where(f), f["name"], f"{f['amount']:g} {f['unit']}",
                      f"{f['calories']:g}"] for f in r["foods"]],
                    title=f"Summary: {r['date']}")
        if r["exercises"]:
            print_table(["Exercise", "Source", "Min", "Cal"],
                        [[x["name"], x["source"], x["minutes"] or "",
                          f"{x['calories']:g}" + ("" if x["credited"] else " (in adjustment)")]
                         for x in r["exercises"]])
        print_status(r)
    emit(result, as_json, human)


@main.command()
@click.argument("query", required=False)
@click.option("--limit", type=int, default=15, show_default=True)
@click.option("--refresh", is_flag=True, help="Re-read the last 30 days from LoseIt first")
@json_option
@cli_error_handler
def recent(query: str | None, limit: int, refresh: bool, as_json: bool):
    """Foods you've logged, best match / most recent first (like the app)."""
    from loseit.client.api import LoseItAPI
    from loseit.cli.formatting import print_table

    foods = LoseItAPI().recent_foods(query, limit=limit, refresh=refresh)
    emit({"foods": foods}, as_json, lambda d: print_table(
        ["Food ID", "Name", "Last", "Usual amount", "Times"],
        [[f["food_id"][:8], f["name"], f["last_date"], f"{f['last_amount']:g} {f['last_unit']}",
          str(f["times"])] for f in d["foods"]],
        title="Recent foods" + (f": {query}" if query else "")))


@main.command()
@click.argument("query")
@click.option("--limit", type=int, default=10, show_default=True)
@click.option("--brand", default=None, metavar="BRAND",
              help="Only foods of this brand (live database filter)")
@click.option("--live", is_flag=True,
              help="Always merge live database results (search is local-first by default)")
@json_option
@cli_error_handler
def search(query: str, limit: int, brand: str | None, live: bool, as_json: bool):
    """Search LoseIt's food database."""
    from loseit.client.api import LoseItAPI
    from loseit.cli.formatting import print_table

    results = LoseItAPI().search_foods(query, limit=limit, brand=brand, live=live)
    emit({"results": results}, as_json, lambda d: print_table(
        ["Food ID", "Name", "Brand", "Serving", "Cal"],
        [[r["food_id"][:8], r["name"], r["brand"], r.get("serving", ""),
          f"{r['calories']:g}" if "calories" in r else ""] for r in d["results"]],
        title=f"Search: {query}"))


@main.command()
@click.argument("code")
@json_option
@cli_error_handler
def barcode(code: str, as_json: bool):
    """Look up a food by its barcode/UPC in the live database. The
    result's food id can be logged like any search result."""
    from loseit.client.api import LoseItAPI
    from loseit.cli.formatting import print_table

    result = LoseItAPI().barcode_search(code)
    if result is None:
        fail(f"No food found for barcode {code}", EXIT_ERROR, "not_found", as_json)
    emit({"result": result}, as_json, lambda d: print_table(
        ["Food ID", "Name", "Brand", "Serving", "Cal"],
        [[result["food_id"][:8], result["name"], result["brand"],
          result.get("serving", ""),
          f"{result['calories']:g}" if "calories" in result else ""]],
        title=f"Barcode: {code}"))


@main.command()
@click.argument("text")
@json_option
@cli_error_handler
def nl(text: str, as_json: bool):
    """Parse free text into foods ('2 eggs and a cup of milk') using
    the app's text-to-food service. Matched foods can be logged by id."""
    from loseit.client.api import LoseItAPI
    from loseit.cli.formatting import print_table

    result = LoseItAPI().natural_language(text)

    def human(d):
        print_table(
            ["Food ID", "Name", "Amount", "Cal", "From text"],
            [[m["food_id"][:8], m["name"], f"{m['quantity']:g} {m['unit']}",
              f"{m['calories']:g}" if m["calories"] is not None else "",
              m["original_text"]] for m in d["matched"]],
            title="Parsed foods")
        for unmatched in d["unmatched"]:
            click.echo(f"  (no match: {unmatched})")
    emit(result, as_json, human)


@main.command()
@click.argument("food_id")
@json_option
@cli_error_handler
def food(food_id: str, as_json: bool):
    """A food's serving sizes and nutrition (id or recent-food id prefix)."""
    from loseit.client.api import LoseItAPI
    from loseit.cli.formatting import print_table

    info = LoseItAPI().get_food(food_id)
    emit(info, as_json, lambda d: print_table(
        ["Amount", "Unit", "Calories"],
        [[f"{s['amount']:g}", s["unit"], f"{s['calories']:g}"] for s in d["servings"]],
        title=d["name"] + (f" ({d['brand']})" if d["brand"] else "")))


@main.command("food-create")
@click.argument("name")
@click.option("--set", "nutrients", multiple=True, metavar="NAME=VALUE", required=True,
              help="Nutrient per serving, e.g. --set calories=150 --set protein_g=6 "
                   "(repeatable). Names: calories, fat_g, saturated_fat_g, cholesterol_mg, "
                   "sodium_mg, carbs_g, fiber_g, sugar_g, protein_g")
@click.option("--brand", default="", help="Brand / product name")
@click.option("--icon", "category", default="Default",
              help="Icon category (e.g. Milk, Cereal, Default)")
@click.option("--amount", type=float, default=1.0, show_default=True,
              help="Serving amount the nutrients describe")
@click.option("--unit", default="Serving", show_default=True,
              help="Serving unit the nutrients describe")
@json_option
@cli_error_handler
def food_create(name: str, nutrients: tuple[str, ...], brand: str, category: str,
                amount: float, unit: str, as_json: bool):
    """Create a custom food with one serving size and its nutrients."""
    from loseit.client.api import LoseItAPI

    parsed: dict[str, float] = {}
    for item in nutrients:
        key, sep, value = item.partition("=")
        if not sep:
            raise ValueError(f"--set expects NAME=VALUE, got {item!r}")
        parsed[key.strip()] = float(value)
    result = LoseItAPI().create_custom_food(name, parsed, brand=brand,
                                            category=category, unit=unit, amount=amount)
    emit(result, as_json, lambda d: click.echo(
        f"Created {d['name']} ({d['food_id']})"))


@main.command("food-backup")
@click.argument("food_id")
@json_option
@cli_error_handler
def food_backup(food_id: str, as_json: bool):
    """Back up a food's full stored object (JSON in ~/.config/loseit/food-backups/)."""
    from loseit.client.api import LoseItAPI

    result = LoseItAPI().backup_food(food_id)
    emit(result, as_json, lambda d: click.echo(f"Backed up {d['name']} → {d['backup']}"))


@main.command("food-edit")
@click.argument("food_id")
@click.option("--set", "nutrients", multiple=True, metavar="NAME=VALUE",
              help="Nutrient per base serving, e.g. --set protein_g=0 (repeatable). "
                   "Names: calories, fat_g, saturated_fat_g, cholesterol_mg, sodium_mg, "
                   "carbs_g, fiber_g, sugar_g, protein_g")
@click.option("--add-serving", "servings", multiple=True, metavar="'AMOUNT UNIT'",
              help="Add a serving size, e.g. --add-serving '1 Fluid ounce' (repeatable)")
@json_option
@cli_error_handler
def food_edit(food_id: str, nutrients: tuple[str, ...], servings: tuple[str, ...],
              as_json: bool):
    """Edit a food's stored nutrients / serving sizes (backs the food up first).

    The edit is written through the mobile sync API (the same path the
    app uses); the pre-edit state is backed up first and can be put
    back with 'loseit food-restore'.
    """
    from loseit.client.api import LoseItAPI

    parsed: dict[str, float] = {}
    for item in nutrients:
        name, sep, value = item.partition("=")
        if not sep:
            raise ValueError(f"--set expects NAME=VALUE, got {item!r}")
        parsed[name.strip()] = float(value)
    added: list[tuple[float, str]] = []
    for item in servings:
        amount, _, unit = item.strip().partition(" ")
        if not unit:
            raise ValueError(f"--add-serving expects 'AMOUNT UNIT', got {item!r}")
        added.append((float(amount), unit))
    result = LoseItAPI().edit_food(food_id, nutrients=parsed, add_servings=added)

    def human(d):
        click.echo(f"{d['name']}: nutrients set {d['nutrients_set']}; "
                   f"servings: {', '.join(d['servings'])}")
        click.echo(f"Backup: {d['backup']}")

    emit(result, as_json, human)


@main.command("food-restore")
@click.argument("backup_file")
@json_option
@cli_error_handler
def food_restore(backup_file: str, as_json: bool):
    """Write a food backup file back to LoseIt (current state is backed up first)."""
    from loseit.client.api import LoseItAPI

    result = LoseItAPI().restore_food(backup_file)
    emit(result, as_json, lambda d: click.echo(
        f"Restored {d['name']} from {d['restored_from']} "
        f"(safety backup: {d['backup']})"))


@main.command()
@click.argument("query", required=False)
@click.option("--limit", type=int, default=50, show_default=True)
@click.option("--all", "all_versions", is_flag=True,
              help="Include superseded versions (default: current versions only, like the app)")
@json_option
@cli_error_handler
def recipes(query: str | None, limit: int, all_versions: bool, as_json: bool):
    """Your recipes, best name match first when QUERY is given."""
    from loseit.client.api import LoseItAPI
    from loseit.cli.formatting import print_table

    found = LoseItAPI().list_recipes(query, all_versions=all_versions)
    data = {"recipes": found[:limit], "count": len(found)}
    emit(data, as_json, lambda d: print_table(
        ["Recipe ID", "Name", "Icon", "Servings", "Cal/serving"],
        [[r["recipe_id"][:8], r["name"], r.get("icon", ""), f"{r['servings']:g} {r['serving_unit']}",
          f"{r['calories_per_serving']:g}"] for r in d["recipes"]],
        title=f"Recipes ({d['count']})" + (f": {query}" if query else "")))


@main.command()
@click.argument("ref")
@click.option("--all", "all_versions", is_flag=True,
              help="Also resolve names that only match superseded/retired versions")
@json_option
@cli_error_handler
def recipe(ref: str, all_versions: bool, as_json: bool):
    """One recipe: servings, ingredients, instructions and per-serving nutrition.

    REF is a recipe name (best match among current versions) or a recipe id
    prefix from `recipes` (an id reaches any version, current or retired).
    """
    from loseit.client.api import LoseItAPI
    from loseit.cli.formatting import print_table

    info = LoseItAPI().get_recipe(ref, all_versions=all_versions)

    def human(d):
        print_table(["Amount", "Unit", "Ingredient", "Cal"],
                    [[f"{i['amount']:g}", i["unit"], i["name"], f"{i['calories']:g}"]
                     for i in d["ingredients"]],
                    title=f"{d['name']} — makes {d['servings']:g} {d['serving_unit']}, "
                          f"{d['calories_per_serving']:g} cal/serving"
                          + (f", icon: {d['icon']}" if d.get("icon") else ""))
        if not d["current"]:
            click.echo("(retired version — not shown in the app)")
        if d["instructions"]:
            click.echo(d["instructions"])
    emit(info, as_json, human)


@main.command()
@click.argument("query", required=False)
@json_option
def icons(query: str | None, as_json: bool):
    """The icon vocabulary (food categories), one per line.

    QUERY fuzzy-filters: a substring, or words matching the icon's parts
    ("frost" and "choc frost" both find FrostingChocolate). Offline — this
    reads the vocabulary shipped with the CLI, no login needed.
    """
    from loseit.client.icons import filter_icons, icon_vocabulary

    found = filter_icons(query)
    data = {"icons": found, "count": len(found), "total": len(icon_vocabulary())}

    def human(d):
        if not d["icons"]:
            click.echo(f"No icons match {query!r}.")
        for icon in d["icons"]:
            click.echo(icon)
    emit(data, as_json, human)


@main.command()
@click.option("--days", type=int, default=90, show_default=True)
@click.option("--set", "set_weight", type=float, default=None, metavar="LB",
              help="Record a weigh-in of this many pounds (with --date; default today)")
@click.option("--delete", "delete_weight", is_flag=True,
              help="Delete the weigh-in on --date (default today)")
@click.option("--date", "target_date", default=None, shell_complete=complete_date,
              help="Day for --set/--delete (e.g. yesterday, 2026-12-01)")
@json_option
@cli_error_handler
def weight(days: int, set_weight: float | None, delete_weight: bool,
           target_date: str | None, as_json: bool):
    """Recorded weigh-ins; --set records one, --delete removes one."""
    from loseit.client.api import LoseItAPI
    from loseit.cli.formatting import print_table

    api = LoseItAPI()
    if set_weight is not None:
        result = api.log_weight(set_weight, _date(target_date) if target_date else None)
        emit({"weight": result}, as_json,
             lambda d: click.echo(f"✓ {d['weight']['date']}: {d['weight']['weight']:.1f} lb"))
        return
    if delete_weight:
        result = api.delete_weight(_date(target_date) if target_date else None)
        emit({"weight": result}, as_json,
             lambda d: click.echo(f"✓ Deleted weigh-in on {d['weight']['date']} "
                                  f"({d['weight']['weight']:.1f} lb)"))
        return
    results = api.get_weight_history(days)

    def human(d):
        if not d["weight_history"]:
            click.echo(f"No weigh-ins in the last {days} days.")
            return
        rows, prev = [], None
        for r in d["weight_history"]:
            rows.append([r["date"], f"{r['weight']:.1f}", "" if prev is None else f"{r['weight'] - prev:+.1f}"])
            prev = r["weight"]
        print_table(["Date", "Weight (lbs)", "Change"], rows, title=f"Weight, last {days} days")
    emit({"weight_history": results, "days": days}, as_json, human)


# ──────────────────────────────────────────────
# Writing
# ──────────────────────────────────────────────

@main.command()
@click.argument("items", nargs=-1, required=True, shell_complete=complete_food)
@click.option("--meal", type=MEAL_CHOICE, default=None,
              help="Meal for items without a 'meal:' prefix [default: by time of day; "
                   "other days: the food's usual meal]")
@date_option
@click.option("--amount", type=float, default=None, help="Amount in --unit (single item)")
@click.option("--unit", default=None, help="Unit: g, oz, cup, ml, serving, ... (single item)")
@click.option("--servings", type=float, default=None, help="Number of default servings (single item)")
@click.option("--pending/--counted", default=None,
              help="Pending entries are planned, not counted until confirmed in the app "
                   "[default: pending on future days]")
@click.option("--dry-run", is_flag=True, help="Show which foods would be logged, without logging")
@json_option
@cli_error_handler
def log(items: tuple[str, ...], meal: str | None, target_date: str | None, amount: float | None,
        unit: str | None, servings: float | None, pending: bool | None, dry_run: bool, as_json: bool):
    """Log one or more foods in one call.

    \b
    ITEM is "[meal:] [amount][unit] food" or a food id:
      loseit log bagel                       your usual bagel, usual amount
      loseit log "2 eggs" "coffee" --meal breakfast
      loseit log "lunch: 150g chicken breast" "dinner: 1 cup rice"
      loseit log 1bc020d4 --amount 150 --unit g
      loseit log "1 can cola ~140cal" --date yesterday
      loseit log "lunch: salad" --date tomorrow    pending until confirmed in the app
    """
    from loseit.client.api import LoseItAPI
    from loseit.client.parse import parse_item

    parsed = [parse_item(t) for t in items]
    if amount is not None or unit is not None or servings is not None:
        if len(parsed) != 1:
            raise click.UsageError("--amount/--unit/--servings apply to a single item")
        if amount is not None and servings is not None:
            raise click.UsageError("Use either --amount or --servings, not both")
        p = parsed[0]
        p.amount, p.unit = (servings, None) if servings is not None else (amount, unit or p.unit)
        if p.amount is None:
            p.unit = unit
    api = LoseItAPI()
    day = _date(target_date)
    if dry_run:
        plans = [api.describe_plan(p) for p in api.plan_items(parsed, _meal(meal), day)]
        from loseit.client.api import default_pending
        emit({"would_log": plans, "date": day.isoformat(),
              "pending": default_pending(day) if pending is None else pending}, as_json,
             lambda d: [(click.echo(f"{x['input']} → {x['amount']:g} {x['unit']} {x['name']} — "
                                    f"{x['calories']:g} cal → {x['meal']} [{x['matched_by']}]"),
                         _human_notes(x)) for x in d["would_log"]])
        return
    result = api.log_items(parsed, _meal(meal), day, pending)

    def human(r):
        for e in r["logged"]:
            src = "" if e["matched_by"] == "id" else f" [{e['matched_by']}]"
            click.echo(f"✓ {e['amount']:g} {e['unit']} {e['name']} — {e['calories']:g} cal → "
                       f"{_where(e)} ({e['entry_id'][:8]}){src}")
            _human_notes(e)
        _human_day(r["day"])
    emit(result, as_json, human)


@main.command()
@click.argument("entry", shell_complete=complete_entry)
@date_option
@click.option("--amount", type=float, default=None, help="New amount (in --unit, or the logged unit)")
@click.option("--unit", default=None, help="New unit")
@click.option("--servings", type=float, default=None, help="New number of default servings")
@click.option("--meal", type=MEAL_CHOICE, default=None, help="Move to another meal")
@click.option("--move-to", default=None, shell_complete=complete_date, help="Move to another day")
@click.option("--food", default=None, shell_complete=complete_food,
              help='Swap in another food: id (prefix ok) or text like "whole wheat bread"')
@json_option
@cli_error_handler
def edit(entry: str, target_date: str | None, amount: float | None, unit: str | None,
         servings: float | None, meal: str | None, move_to: str | None, food: str | None,
         as_json: bool):
    """Change a logged food's amount, unit, meal or day, or swap the food.

    \b
    ENTRY is an entry id (prefix ok) or the food's name, e.g. "bagel".
      loseit edit "peanut butter" --amount 2 --date yesterday
      loseit edit bread --food "whole wheat bread" --date yesterday
    """
    from loseit.client.api import LoseItAPI

    if amount is not None and servings is not None:
        raise click.UsageError("Use either --amount or --servings, not both")
    if all(v is None for v in (amount, unit, servings, meal, move_to, food)):
        raise click.UsageError("Nothing to change: give --amount/--unit/--servings/--meal/--move-to/--food")
    result = LoseItAPI().edit_entry(entry, _date(target_date), amount=amount, unit=unit,
                                    servings=servings, meal=_meal(meal),
                                    move_to=_date(move_to) if move_to else None, food=food)

    def human(r):
        e = r["updated"]
        was = f" (was {e['replaced']['name']})" if "replaced" in e else ""
        click.echo(f"✓ {e['name']}: {e['amount']:g} {e['unit']} — {e['calories']:g} cal, "
                   f"{_where(e)} on {e['date']} ({e['entry_id'][:8]}){was}")
        _human_notes(e)
        _human_day(r["day"])
    emit(result, as_json, human)


@main.command()
@click.argument("entries", nargs=-1, shell_complete=complete_entry)
@date_option
@click.option("--all", "all_entries", is_flag=True, help="Delete every food entry on the day")
@click.option("--meal", type=MEAL_CHOICE, default=None, help="Only entries in this meal")
@json_option
@cli_error_handler
def delete(entries: tuple[str, ...], target_date: str | None, all_entries: bool,
           meal: str | None, as_json: bool):
    """Delete logged foods by entry id (prefix ok) or food name, or --all."""
    from loseit.client.api import LoseItAPI

    if bool(entries) == all_entries:
        raise click.UsageError("Give entry ids, or --all (not both)")
    result = LoseItAPI().delete_entries(_date(target_date), list(entries), all_entries, _meal(meal))

    def human(r):
        if not r["deleted"]:
            click.echo("Nothing to delete.")
        for e in r["deleted"]:
            click.echo(f"✓ Deleted {e['name']} ({_where(e)}, {e['entry_id'][:8]})")
        _human_day(r["day"])
    emit(result, as_json, human)


@main.command("recipe-create")
@click.argument("name")
@click.argument("ingredients", nargs=-1, required=True)
@click.option("--servings", type=float, default=1.0, show_default=True,
              help="How many servings the recipe makes")
@click.option("--instructions", default="", help="Cooking instructions / notes")
@click.option("--icon", default=None, metavar="ICON",
              help="Icon for the recipe (see 'loseit icons'); default: auto-pick from the name")
@click.option("--no-icon", is_flag=True, help="Don't set an icon (skip the auto-pick)")
@json_option
@cli_error_handler
def recipe_create(name: str, ingredients: tuple[str, ...], servings: float,
                  instructions: str, icon: str | None, no_icon: bool, as_json: bool):
    """Create a recipe. INGREDIENTS are log-style items ("100g greek yogurt",
    "1 tbsp honey"), resolved from your recent foods first, then search."""
    from loseit.client.api import LoseItAPI
    from loseit.client.parse import parse_item

    if icon is not None and no_icon:
        raise click.UsageError("Give --icon or --no-icon, not both")
    result = LoseItAPI().create_recipe(name, servings, instructions,
                                       [parse_item(t) for t in ingredients],
                                       icon=icon, auto_icon=not no_icon)

    def human(r):
        click.echo(f"✓ Recipe {r['name']!r}: makes {r['servings']:g} {r['serving_unit']}, "
                   f"{r['calories_per_serving']:g} cal/serving ({r['recipe_id'][:8]})")
        for i in r["ingredients"]:
            click.echo(f"  {i['amount']:g} {i['unit']} {i['name']} — {i['calories']:g} cal")
        _human_icon(r.get("icon_pick"))
    emit(result, as_json, human)


def _human_icon(info: dict | None) -> None:
    if not info:
        return
    if info.get("icon"):
        how = {"explicit": "as given",
               "auto": f"auto-picked, {info['confidence']:.0%} confidence"}.get(
                   info.get("source"), info.get("source", ""))
        click.echo(f"  icon: {info['icon']} ({how})")
    elif info.get("source") == "auto":
        hint = (f"; closest vocabulary match: {info['suggested']}"
                if info.get("suggested") else "")
        click.echo("  icon: none — no confident auto-pick for the name "
                   f"(set one with 'loseit recipe-icon'){hint}")


@main.command("recipe-icon")
@click.argument("ref")
@click.argument("icon", required=False)
@click.option("--all", "all_versions", is_flag=True,
              help="Also resolve names that only match superseded/retired versions")
@json_option
@cli_error_handler
def recipe_icon(ref: str, icon: str | None, all_versions: bool, as_json: bool):
    """Set a recipe's icon (its category, shown in the app's lists and log).

    REF resolves like `recipe`. With ICON, it must be in the vocabulary
    (see `loseit icons`). Without ICON, an icon is auto-picked from the
    recipe's name using database foods with similar names, and the pick is
    shown before it is applied.
    """
    from loseit.client.api import LoseItAPI

    api = LoseItAPI()
    pick = None
    if icon is None:
        info = api.get_recipe(ref, all_versions=all_versions)
        pick = api.pick_icon(info["name"])
        if pick is None:
            fail(f"No confident icon pick for {info['name']!r}; "
                 "give one explicitly (see 'loseit icons')", EXIT_ERROR, "no_pick", as_json)
        icon = pick["icon"]
        if not json_mode(as_json):
            evidence = "; ".join(f"{e['name']} → {e['category']}" for e in pick["evidence"])
            click.echo(f"Auto-picked {icon!r} for {info['name']!r} "
                       f"({pick['confidence']:.0%} confidence)"
                       + (f": {evidence}" if evidence else " (vocabulary match)"))
    result = api.set_recipe_icon(ref, icon, all_versions=all_versions)
    if pick is not None:
        result["pick"] = pick

    def human(r):
        click.echo(f"✓ {r['name']}: icon {r['icon']!r} "
                   f"(was {r['previous_icon']!r})" if r["previous_icon"] else
                   f"✓ {r['name']}: icon {r['icon']!r}")
    emit(result, as_json, human)


@main.command("recipe-delete")
@click.argument("ref")
@click.option("--all", "all_versions", is_flag=True,
              help="Also resolve names that only match superseded/retired versions")
@json_option
@cli_error_handler
def recipe_delete(ref: str, all_versions: bool, as_json: bool):
    """Delete a recipe by name (best match among current versions) or
    recipe id prefix."""
    from loseit.client.api import LoseItAPI

    result = LoseItAPI().delete_recipe(ref, all_versions=all_versions)

    def human(r):
        d = r["deleted"]
        click.echo(f"✓ Deleted recipe {d['name']!r} ({d['recipe_id'][:8]})")
    emit(result, as_json, human)


@main.command()
@click.option("--from", "from_date", required=True, shell_complete=complete_date, help="Day to copy from (e.g. yesterday)")
@click.option("--meal", type=MEAL_CHOICE, default=None, help="Only this meal [default: whole day]")
@date_option
@click.option("--to-meal", type=MEAL_CHOICE, default=None, help="Put the copies in this meal")
@json_option
@cli_error_handler
def copy(from_date: str, meal: str | None, target_date: str | None, to_meal: str | None, as_json: bool):
    """Copy a meal or whole day to another day (default: today).

    \b
      loseit copy --from yesterday --meal breakfast
      loseit copy --from 2026-10-01 --meal dinner --to-meal lunch --date tomorrow
    """
    from loseit.client.api import LoseItAPI

    result = LoseItAPI().copy_entries(_date(from_date), _date(target_date), _meal(meal), _meal(to_meal))

    def human(r):
        for e in r["copied"]:
            click.echo(f"✓ {e['amount']:g} {e['unit']} {e['name']} — {e['calories']:g} cal → "
                       f"{_where(e)} ({e['entry_id'][:8]})")
        _human_day(r["day"])
    emit(result, as_json, human)


def _human_notes(e: dict) -> None:
    for note in e.get("notes", []):
        click.echo(f"  note: {note}")
    alts = e.get("alternatives") or []
    if alts:
        click.echo("  other matches: " + "; ".join(
            f"{a['name']}" + (f" {a['calories']:g} cal" if "calories" in a else "") + f" ({a['food_id'][:8]})"
            for a in alts))


def _human_day(day: dict) -> None:
    rem = day["calories_remaining"]
    left = f"{rem:.0f} left" if rem >= 0 else f"{-rem:.0f} over"
    click.echo(f"  {day['date']}: {day['calories_consumed']:.0f} / "
               f"{day['calorie_budget'] + day['exercise_calories']:.0f} cal, {left}")
