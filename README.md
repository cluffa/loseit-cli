# loseit-cli

A command-line client for [Lose It!](https://www.loseit.com) that's built for AI assistants. You tell your assistant what you ate, and it logs it in one command:

```bash
$ loseit log "dinner: 6 oz grilled salmon" "dinner: 1 cup brown rice" "snacks: 1 can cola ~140cal"
✓ 6 Ounce Salmon, grilled — 300 cal → dinner (5c1e…)
✓ 1 Cup Brown Rice, Cooked — 216 cal → dinner (8a02…)
✓ 1 Can Soda, Coke — 140 cal → snacks (8e4e…)
  other matches: Soda, Diet Coke 0 cal (05d160ee); Soda, Coke Zero 0 cal (b27c44be); …
  2026-10-05: 656 / 1800 cal, 1144 left
```

It can log, edit, swap, move, copy and delete foods; show a day's budget, burn target, deficit and macros; search the food database (results include calories); and list weigh-ins. When piped, output is JSON with structured errors and exit codes.

> Built with AI assistance (Claude Code). It is unofficial and uses the same private API as LoseIt's mobile app, which can change without notice.

## Install

You need Python 3.10+ and [uv](https://docs.astral.sh/uv/).

```bash
uv tool install git+https://github.com/cluffa/loseit-cli
LOSEIT_EMAIL=you@example.com LOSEIT_PASSWORD=... loseit login --password
loseit status
```

**Tab completion** (zsh; `bash`/`fish` work too). Add this to `~/.zshrc`:

```bash
eval "$(loseit completion zsh)"
```

It completes commands and options, your recent foods for `log`/`edit --food`, the entries logged on `--date` for `edit`/`delete`, and date words. It reads only the local recents file, so it's instant.

To install from a local checkout (`--editable` to run your working copy): `uv tool install /path/to/loseit-cli`. To upgrade: `uv tool upgrade loseit-cli`, then run `loseit skill install` again.

## Set up your AI assistant

Paste this into Claude Code (or any agent that can run shell commands):

```text
Install the loseit CLI and its agent skill:
1. Run: uv tool install git+https://github.com/cluffa/loseit-cli
   (if uv is missing, install it first: curl -LsSf https://astral.sh/uv/install.sh | sh)
2. Run: loseit skill install
   (Codex: loseit skill install --agent codex; other agents: loseit skill install --dir <their skills dir>)
3. Run: loseit status
   If it exits with code 3 (not logged in), run `loseit login --password` with my
   LOSEIT_EMAIL/LOSEIT_PASSWORD environment variables set, then run `loseit status` again.
4. Read the installed SKILL.md and confirm you're ready to log food for me.
```

The skill teaches the agent the workflow: log everything in one call, pass calorie hints, read `notes` and `alternatives`, and fix mistakes with `edit --food`. It ships with the CLI. `loseit skill` prints it, and `loseit skill install` writes it to `~/.claude/skills/loseit/SKILL.md`.

On a headless machine, log in directly:

- `LOSEIT_EMAIL=... LOSEIT_PASSWORD=... loseit login --password` logs in over HTTP against the mobile app's login API, with no browser. In a terminal it prompts for anything missing. It never takes the password as an argument. The session is cached at `~/.config/loseit/mobile-session.json` (mode 0600).

A login lasts 14 days. The session JWTs have a fixed expiry that use doesn't extend, and LoseIt returns no refresh token, so you log in again when the session runs out — with `--password` that's one non-interactive command. An expired or rejected session exits with code 3 and tells you how to log in again.

(The older `login --export` / `--import` / `--cookies` options belong to the retired web-app client and don't carry the mobile session.)

## Usage

```bash
loseit status [--date yesterday]                 # budget, eaten, remaining, burn target, deficit, macros
loseit summary [--date D]                        # entries (with ids) + totals
loseit log "lunch: 150g chicken breast" "2 eggs" "bagel"     # no amount = your usual amount
loseit log "1 can cola ~140cal"                   # calorie hint picks the closest match
loseit edit "peanut butter" --amount 2 --date yesterday
loseit edit bread --food "whole wheat bread" --date yesterday   # swap food, keep meal/amount
loseit delete cookies --date yesterday           # or --all [--meal dinner]
loseit copy --from yesterday --meal breakfast    # repeat a meal today
loseit recent [QUERY] / search QUERY / food ID / weight [--days N]
loseit food-backup ID / food-edit ID --set protein_g=0 / food-restore FILE   # food backups + editing (edit backs up first, writes via the mobile API)
loseit barcode CODE / nl "2 eggs and a cup of milk"   # barcode lookup; free-text parsing
loseit recipes / recipe REF / recipe-create NAME "INGREDIENT"...   # recipes; create auto-picks an icon
loseit recipe-icon REF [ICON] / icons [QUERY]    # set a recipe's icon; browse the icon vocabulary
```

Dates are `today`, `yesterday`, `tomorrow`, `±N` or `YYYY-MM-DD`. Foods resolve from your recent foods first (with the amount you usually log), then from a local snapshot of your database, then from LoseIt's live search. Ids from `recent`/`search` output work as 8-character prefixes. Run `loseit --help` or `loseit <command> --help` for details.

## How it works

Lose It! retired its GWT-RPC web service in December 2026, so this client speaks the mobile app's protocol instead:

1. **Logs in** against `api.loseit.com/account/login` (a plain password grant; no browser). The session JWTs are cached at `~/.config/loseit/mobile-session.json`.
2. **Reads from a local snapshot**: the sync gateway's full-database download (SQLite) at `~/.config/loseit/snapshot.sqlite`, kept current with incremental sync pulls keyed by a sync token. Local-only indexes are added to the snapshot cache, which keeps searches and resolution fast.
3. **Writes as protobuf transaction bundles** to the gateway (`user/loseItTransactionBundle`), following the app's transaction discipline. Deletes are full-object tombstones — never `deleteByIds`, which addresses rows by a legacy id that is `-1` for every modern row. Each bundle carries the snapshot's sync token, so if the account changed in the app since the snapshot, the gateway's conflict response (HTTP 409) stops the write instead of overwriting the newer state.
4. **Verifies every write against the server**: after sending, a sync pull must echo the change back (with a full download as fallback) before the write is reported as saved.
5. **Resolves plain-text items** against a local index of your recent foods (`~/.config/loseit/recent-foods.json`), then the snapshot, then the live food-database search; logging a live-only food registers it in the same bundle.

[`docs/HANDOFF.md`](docs/HANDOFF.md) has the architecture, verified field positions and project status.

## Development

```bash
uv venv && uv pip install -e . pytest
.venv/bin/pytest tests/ -q
```

Tests run offline against a fixture database with a fake sync gateway (347 tests).
