# rumik-evals

`pa-evals`: an eval suite for a personal assistant (Hermes Agent). The assistant works in a simulated world (calendar, email, reminders, restaurant bookings) served as an MCP tool server, and each of 19 cases is graded against a hand-written answer key. See [PLAN.md](PLAN.md) for the full design.

## First command for a reviewer

```bash
uv run evals replay recorded/baseline
```

It re-grades every recorded run with no network and no API key, and fails if any grade differs from the stored one. Then:

```bash
uv run evals report recorded/baseline recorded/repeats --out report.md
```

## Install

Requires [uv](https://docs.astral.sh/uv/); Python 3.12 is fetched automatically.

```bash
uv sync
```

Hermes is installed separately, outside the project venv, so its dependencies cannot clash:

```bash
curl -fsSL https://hermesagent.com/install.sh | bash
```

This suite was built against Hermes Agent v1.0.2 (2026.9.24). The installer puts `hermes` in `~/.local/bin`; if that is not on `PATH`, set `hermes.bin` in `config/default.yaml`. Notes on the flags and the day-1 checks are in [docs/hermes-notes.md](docs/hermes-notes.md).

## Configure the models

Nothing in the code names a provider. Fill in `config/default.yaml`:

```yaml
model:                 # assistant under test (Hermes and DirectLoop)
  provider: anthropic
  name: <model name>
  api_key_env: ANTHROPIC_API_KEY
judge:                 # grader for `check: judge`, always temperature 0
  provider: anthropic
  name: <model name>
  api_key_env: ANTHROPIC_API_KEY
```

Then export the key named in `api_key_env`. Only that one variable is passed to Hermes.

## Run

| Command | What it does | Offline |
| --- | --- | --- |
| `evals validate-cases` | Loads and validates every case file | Yes |
| `evals run --case T1 --assistant scripted --script good_T1` | Runs a case with a fixture script, no model | Yes |
| `evals run --case T1` | Runs a case against Hermes (default assistant) | No |
| `evals run --all --repeat-config --out recorded` | One run per case in `recorded/baseline/`, five per repeated case in `recorded/repeats/` | No |
| `evals run --case C1 --assistant direct` | DirectLoop fallback (litellm tool loop) | No |
| `evals grade <run_dir> [--rejudge]` | Re-grades one run | Yes, without `--rejudge` |
| `evals replay <folder>` | Re-grades every run in a folder | Yes |
| `evals check-fixtures [--code-only] [--record]` | Grades every fixture script and compares with `fixtures/expected.yaml` | Yes, without `--record` |
| `evals export-for-labelling` | Writes `labels/to_label.csv` (~30 judge items, at least 10 judged fail) | Yes |
| `evals judge-agreement` | Compares `labels/judge_labels.csv` with stored verdicts | Yes |
| `evals report <folder>... --out report.md` | Builds the report | Yes |
| `evals new-case <id>` | Writes a commented case skeleton | Yes |

`uv run pytest` runs the tests offline.

Judge verdicts are stored in each run's `judge.json` with a hash of their input. Replay reuses a stored verdict when the hash matches and returns `cannot_verify` otherwise; `cannot_verify` never counts as a pass. Fixtures that depend on the judge stay `pending` until `evals check-fixtures --record` is run once with a judge model.

## Add a case

1. `uv run evals new-case X1` and fill in `world`, `timeline` and `expect` in `cases/X1.yaml`. Dates are absolute ISO values in the week of Monday 1 February 2027.
2. Write `fixtures/scripts/good_X1.yaml`: the tool calls and replies of a correct assistant.
3. Add `- {name: good_X1, case: X1, status: pass}` to `fixtures/expected.yaml`, plus a fixture that should fail for each new check.
4. `uv run evals check-fixtures` (add `--record` if the case has judge checks).

## Layout

```text
config/default.yaml     now, time zone, models, Hermes, repeats
config/soul.md          fixed system prompt, recorded by hash with every run
cases/                  _base.yaml + one YAML per case (T1 ... I3b)
src/pa_evals/
  world/                state, tools, faults, late events, gateway, MCP server
  assistants/           hermes_cli, direct_loop, scripted
  runner/               run_case, recorder, diff (state_at)
  checks/               primitives, evaluate, judge, triage, fixtures, labels
  report/               aggregate, render
fixtures/               scripts/ for the Scripted adapter, expected.yaml
labels/                 hand labels, written by a person only
recorded/               committed runs (baseline, repeats, fixtures)
runs/                   scratch runs, git-ignored
docs/hermes-notes.md    Hermes day-1 checks
```

Each run folder holds `meta.json`, `world_initial.json`, `world_final.json`, `calls.jsonl`, `turns.jsonl`, `events.jsonl`, `transcript.json`, `grade.json`, `judge.json` and, for Hermes, `stdout.log`, `stderr.log` and `hermes_config.yaml`. Hermes itself runs in one reused home (`runs/.hermes_home`, git-ignored) whose state is wiped before every run.
