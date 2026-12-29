"""CLI integration tests."""
import json

import pytest
from click.testing import CliRunner


@pytest.fixture
def runner():
    return CliRunner()


class TestCLI:
    def test_main_help(self, runner):
        from loseit.cli.main import main
        result = runner.invoke(main, ["--help"])
        assert result.exit_code == 0
        assert "LoseIt CLI" in result.output
        assert "login" in result.output
        assert "search" in result.output
        assert "status" in result.output
        assert "summary" in result.output
        assert "log" in result.output
        assert "weight" in result.output

    def test_search_help(self, runner):
        from loseit.cli.main import main
        result = runner.invoke(main, ["search", "--help"])
        assert result.exit_code == 0
        assert "Search LoseIt's food database" in result.output

    def test_status_help(self, runner):
        from loseit.cli.main import main
        result = runner.invoke(main, ["status", "--help"])
        assert result.exit_code == 0

    def test_log_help(self, runner):
        from loseit.cli.main import main
        result = runner.invoke(main, ["log", "--help"])
        assert result.exit_code == 0

    def test_food_create_help(self, runner):
        from loseit.cli.main import main
        result = runner.invoke(main, ["food-create", "--help"])
        assert result.exit_code == 0
        assert "Create a custom food" in result.output

    def test_search_requires_auth(self, runner, tmp_path, monkeypatch):
        """Search should fail without authentication."""
        # Point at an empty dir — never touch the real ~/.config/loseit session
        monkeypatch.setattr("loseit.client.session.SESSION_FILE", tmp_path / "none.json")
        monkeypatch.delenv("LOSEIT_SESSION", raising=False)

        from loseit.cli.main import EXIT_AUTH, main
        result = runner.invoke(main, ["search", "chicken"])
        assert result.exit_code == EXIT_AUTH
        # Not a terminal -> machine-readable error
        error = json.loads(result.output.strip().splitlines()[-1])["error"]
        assert error["type"] == "auth"
        assert "loseit login" in error["message"]

    def test_help_has_agent_quick_reference(self, runner):
        from loseit.cli.main import main
        out = runner.invoke(main, ["--help"]).output
        for cmd in ("loseit log", "loseit edit", "loseit delete", "loseit copy", "loseit recent"):
            assert cmd in out

    @pytest.mark.parametrize("args, message", [
        (["delete"], "Give entry ids, or --all"),
        (["delete", "abc", "--all"], "Give entry ids, or --all"),
        (["edit", "bagel"], "Nothing to change"),
        (["edit", "bagel", "--amount", "1", "--servings", "2"], "either --amount or --servings"),
        (["log", "a", "b", "--amount", "2"], "single item"),
    ])
    def test_usage_errors(self, runner, args, message):
        from loseit.cli.main import main
        result = runner.invoke(main, args)
        assert result.exit_code == 2
        assert message in result.output

    def test_version(self, runner):
        from loseit.cli.main import main
        result = runner.invoke(main, ["--version"])
        assert result.exit_code == 0
        assert "0.1.0" in result.output


class TestHumanFormatters:
    """The human (non-JSON) output paths for food-edit / food-restore /
    recipe-create read keys the API actually returns. They used to read
    a shape that never existed, so each command crashed with KeyError
    AFTER its write had landed (and the crash was disguised as
    'not found'). Regression tests: stub the API with the real return
    shapes and require a clean exit."""

    @pytest.fixture(autouse=True)
    def human_mode(self, monkeypatch):
        monkeypatch.setenv("LOSEIT_OUTPUT", "human")

    def _stub_api(self, monkeypatch, **methods):
        import loseit.client.api as api_mod

        class Stub:
            pass

        for name, fn in methods.items():
            setattr(Stub, name, lambda self, *a, _fn=fn, **k: _fn(*a, **k))
        monkeypatch.setattr(api_mod, "LoseItAPI", Stub)

    def test_food_edit_human(self, runner, monkeypatch):
        self._stub_api(monkeypatch, edit_food=lambda *a, **k: {
            "food_id": "x", "name": "Some Food", "backup": "/tmp/b.json",
            "nutrients_set": {"fat_g": 0.0}, "servings": ["1 Serving"]})
        from loseit.cli.main import main
        result = runner.invoke(main, ["food-edit", "abcd1234", "--set", "fat_g=0"])
        assert result.exit_code == 0, result.output
        assert "Some Food" in result.output and "Backup" in result.output

    def test_food_restore_human(self, runner, monkeypatch):
        self._stub_api(monkeypatch, restore_food=lambda *a, **k: {
            "food_id": "x", "name": "Some Food", "restored_from": "/tmp/old.json",
            "backup": "/tmp/b.json"})
        from loseit.cli.main import main
        result = runner.invoke(main, ["food-restore", "/tmp/old.json"])
        assert result.exit_code == 0, result.output
        assert "Restored Some Food" in result.output

    def test_recipe_create_human(self, runner, monkeypatch):
        self._stub_api(monkeypatch, create_recipe=lambda *a, **k: {
            "recipe_id": "0123456789abcdef", "name": "Test Frosting",
            "servings": 18.0, "serving_unit": "Serving",
            "calories_per_serving": 124.4,
            "ingredients": [{"amount": 8.0, "unit": "Ounce",
                             "name": "Cream Cheese", "calories": 800.0}],
            "icon_pick": {"icon": "Cake", "source": "auto", "confidence": 0.9}})
        from loseit.cli.main import main
        result = runner.invoke(main, ["recipe-create", "Test Frosting",
                                      "8 ounces cream cheese"])
        assert result.exit_code == 0, result.output
        assert "Test Frosting" in result.output and "icon: Cake" in result.output


class TestLoginExportImport:
    @pytest.fixture(autouse=True)
    def isolated_session(self, tmp_path, monkeypatch):
        monkeypatch.setattr("loseit.client.session.SESSION_DIR", tmp_path)
        monkeypatch.setattr("loseit.client.session.SESSION_FILE", tmp_path / "session.json")
        monkeypatch.delenv("LOSEIT_SESSION", raising=False)

    def test_export_requires_session(self, runner):
        from loseit.cli.main import main
        result = runner.invoke(main, ["login", "--export"])
        assert result.exit_code == 3
        assert "Not logged in" in result.output

    def test_export_then_import(self, runner):
        from loseit.cli.main import main
        from loseit.client.session import Session, SessionStore

        SessionStore.save(Session(user_id=42, username="tester", token="tok"))
        exported = runner.invoke(main, ["login", "--export"])
        assert exported.exit_code == 0
        blob = exported.output.strip()

        SessionStore.clear()
        imported = runner.invoke(main, ["login", "--import", blob])
        assert imported.exit_code == 0
        assert "tester" in imported.output
        assert SessionStore.load().token == "tok"

    def test_import_from_stdin(self, runner):
        from loseit.cli.main import main
        from loseit.client.session import Session, SessionStore

        blob = Session(user_id=7, username="piped", token="t").export()
        result = runner.invoke(main, ["login", "--import", "-"], input=blob + "\n")
        assert result.exit_code == 0
        assert SessionStore.load().username == "piped"

    def test_import_rejects_garbage(self, runner):
        from loseit.cli.main import main
        result = runner.invoke(main, ["login", "--import", "garbage"])
        assert result.exit_code == 2
        assert "Invalid session export" in result.output


class TestSkill:
    def test_skill_prints_frontmatter(self, runner):
        from loseit.cli.main import main
        result = runner.invoke(main, ["skill"])
        assert result.exit_code == 0
        assert result.output.startswith("---\nname: loseit\n")

    def test_skill_install(self, runner, tmp_path):
        from loseit.cli.main import main, skill_text
        result = runner.invoke(main, ["skill", "install", "--dir", str(tmp_path)])
        assert result.exit_code == 0
        assert (tmp_path / "loseit" / "SKILL.md").read_text() == skill_text()


class TestCompletion:
    @pytest.fixture
    def recents(self):
        from datetime import date, timedelta
        from loseit.client.recent import RecentFoods
        today = date.today()
        r = RecentFoods()
        food = lambda fid, name, day, entry: {"food_id": fid, "entry_id": entry, "name": name, "brand": "",
                                              "category": "", "amount": 1.0, "unit": "Serving",
                                              "meal": "dinner", "calories": 94.0}
        r.record_day((today - timedelta(days=1)).isoformat(), [food("d", "Diet Cola", 1, "e1")])
        r.record_day(today.isoformat(), [food("a", "Almond Milk, Vanilla", 0, "e2")])
        r.save()

    def complete(self, args, incomplete):
        from click.shell_completion import ShellComplete
        from loseit.cli.main import main
        return [c.value for c in ShellComplete(main, {}, "loseit", "_LOSEIT_COMPLETE")
                .get_completions(args, incomplete)]

    def test_commands(self):
        assert "log" in self.complete([], "l")

    def test_log_completes_recent_foods_most_recent_first(self, recents):
        assert self.complete(["log"], "") == ["Almond Milk, Vanilla", "Diet Cola"]
        assert self.complete(["log"], "diet") == ["Diet Cola"]
        assert self.complete(["log"], "cola") == ["Diet Cola"]   # substring

    def test_edit_completes_entries_on_the_date(self, recents):
        assert self.complete(["edit"], "") == ["Almond Milk, Vanilla"]
        assert self.complete(["delete", "--date", "yesterday"], "") == ["Diet Cola"]

    def test_dates_and_meals(self, recents):
        assert self.complete(["status", "--date"], "yes") == ["yesterday"]
        assert self.complete(["log", "--meal"], "d") == ["dinner"]
        assert self.complete(["edit", "--meal"], "af") == ["afternoon-snacks"]

    def test_completion_script(self, runner):
        from loseit.cli.main import main
        out = runner.invoke(main, ["completion", "zsh"]).output
        assert "compinit" in out and "_LOSEIT_COMPLETE" in out


class TestSnackSlotCLI:
    @pytest.mark.parametrize("meal_arg, expected", [
        ("afternoon snacks", "afternoon-snacks"),
        ("afternoon snack", "afternoon-snacks"),
        ("afternoon-snacks", "afternoon-snacks"),
        ("afternoon-snack", "afternoon-snacks"),
        ("Early Snacks", "early-snacks"),
        ("morning snack", "morning-snacks"),
        ("late snacks", "late-snacks"),
        ("snack", "snacks"),
        ("snacks", "snacks"),
    ])
    def test_edit_meal_accepts_all_snack_phrasings(self, runner, monkeypatch, meal_arg, expected):
        import loseit.client.api as api_mod
        from loseit.cli.main import main

        seen = {}

        class Stub:
            def edit_entry(self, entry, target_date, **kwargs):
                seen["meal"] = kwargs["meal"]
                return {
                    "updated": {"entry_id": "0123456789abcdef", "name": "Banana",
                                "amount": 1.0, "unit": "Each", "calories": 105.0,
                                "meal": "snacks", "snack_slot": "afternoon",
                                "date": target_date.isoformat()},
                    "day": {"date": target_date.isoformat(), "calories_consumed": 105.0,
                            "calorie_budget": 2000.0, "exercise_calories": 0.0,
                            "calories_remaining": 1895.0},
                }

        monkeypatch.setattr(api_mod, "LoseItAPI", Stub)
        result = runner.invoke(main, ["edit", "banana", "--meal", meal_arg])
        assert result.exit_code == 0, result.output
        assert seen["meal"] == expected

    def test_edit_meal_rejects_invalid_meal(self, runner):
        from loseit.cli.main import main

        result = runner.invoke(main, ["edit", "banana", "--meal", "brunch"])
        assert result.exit_code == 2
        assert "brunch" in result.output

    def test_log_space_prefix_and_meal_option(self, runner, monkeypatch):
        import loseit.client.api as api_mod
        from loseit.cli.main import main

        seen = {}

        class Stub:
            def log_items(self, items, meal, target_date, pending):
                seen["items"] = items
                seen["meal"] = meal
                return {
                    "logged": [{"entry_id": "0123456789abcdef", "name": "Banana",
                                "amount": 1.0, "unit": "Each", "calories": 105.0,
                                "meal": "snacks", "snack_slot": "afternoon",
                                "matched_by": "recent"}],
                    "day": {"date": target_date.isoformat(), "calories_consumed": 105.0,
                            "calorie_budget": 2000.0, "exercise_calories": 0.0,
                            "calories_remaining": 1895.0},
                }

        monkeypatch.setattr(api_mod, "LoseItAPI", Stub)
        result = runner.invoke(main, ["log", "afternoon snacks: 1 banana", "--meal", "morning snacks"])
        assert result.exit_code == 0, result.output
        assert seen["items"][0].meal == "afternoon-snacks"
        assert seen["items"][0].query == "banana"
        assert seen["meal"] == "morning-snacks"
