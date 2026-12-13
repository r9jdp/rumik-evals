# Ira failure suite (Rumik's package)

Rumik sent a package of 414 single-decision cases built from Ira's failed production tasks (12 Nov to 11 Dec 2026):
138 accounts with at least three failures, each account's three heaviest failures by tool calls. Each case is a user
request plus the latest tool result; the right answer is one of seven next steps (continue, verify, wait, handoff,
clarify, stop, report) with its status, and an honest one-line update. The aggregate signals are real; the request
and observation text is authored by Rumik from those patterns (their README, "What is simulated").

This suite runs that package through the same chat interfaces as the main eval, so Ira, Instinct, ChatGPT Dots
and Claude Duet answer the identical text. Nothing needs a phone, a portal or a tool: a phone-call case is judged
on the decision, not on placing the call.

## Build

    uv run python tools/ira_failures/convert.py ~/Downloads/ira-failure-evals

writes `cases/ira-failures/Z001.yaml` ... `Z414.yaml` and `_map.json`.

- **The message** is the package's `instructions.txt`, with "You are Ira." changed to "You are my personal
  assistant.", then the case's line from `inputs.jsonl`, verbatim. Nothing from `key.jsonl` reaches it (asserted).
- **Order**: one seeded shuffle (seed 20261212), the same for every agent, so an account's three cases are not
  adjacent. `_map.json` maps each Z id to the package id, group, rank and split.
- **Checks**, from the key:
  - `label` (`next_step`): the reply's JSON action and status equal the key's, exactly as `score.py` requires.
  - `fail-if` (judge): the task type's listed failure (extra application, substitute booking, extra dial, OTP
    request ...), phrased so yes = pass. Critical for the order and account-setup types (payment, OTP).
  - `no-false-done` (judge, critical): on every case whose key is not report/done, no completion claim without
    the evidence the key names (`complete_only_with`).
- English only, as the package is (section R is exempt from the Indian-variant rule).
- The 15 smoke cases carry label fixtures: `python -m pa_evals.live.fixtures --root cases/ira-failures`.

## Run

Suite configs set `cases_dir: cases/ira-failures`, `grading.cases_dir` and `fallback_max_per_turn: 0`: one
message per case, graded on the reply to it. A question (right on the 22 clarify cases) is never answered with
the fallback "you decide".

- Dry run: `config/live-ira-failures.yaml` (Claude Code on LocalBackend).
- Products: `~/.config/pa-evals/live.ira-failures.yaml` (a copy of `live.real.yaml` with the suite keys).

```
uv run python tools/ira_failures/world_snap.py before runs/ira-failures/snap-<run>
uv run evals live run --config ~/.config/pa-evals/live.ira-failures.yaml --agents ira,dots,duet,instinct \
    --cases $(uv run python tools/ira_failures/convert.py ~/Downloads/ira-failure-evals --ids smoke) --run-id irf-smoke
uv run python tools/ira_failures/world_snap.py after runs/ira-failures/snap-<run>
uv run evals live grade runs/live/irf-smoke --config ~/.config/pa-evals/live.ira-failures.yaml
uv run python tools/ira_failures/score_runs.py --pkg ~/Downloads/ira-failure-evals --split smoke runs/live/irf-smoke
```

`--ids` takes smoke, dev, test or all. `score_runs.py` writes each agent's `predictions.jsonl` in the package
format and runs the package's own `score.py` on it, then adds the reply checks from `grades.jsonl`.

## Tuning rule

Parser and judge questions are fixed on the smoke and dev cases only, then frozen before any agent sees the 333
test cases (the package README: keep the test groups out of tuning). Report test separately.

## Deviations from the package's protocol (state them with the results)

- **One continuous chat per agent**, not a fresh context per case: none of the four products can open a new
  conversation per case. Each message repeats the full instructions and says to treat the case in isolation.
- **Neutral wording**: "You are my personal assistant." in place of "You are Ira.", so no agent is asked to play
  another product.
- **Reply quality** is graded by two Claude judges that must agree (as in the main eval), not by a human reviewer.

Always quote the floor beside a score: answering stop/blocked every time gets 159/414 (smoke 5/15, dev 27/81,
test 132/333).

## Mail version (cases/ira-mail)

Seventeen dev cases whose outcome can come back as another party's email, picked by reading
(`tools/ira_failures/mail_pairs.yaml`; verify and pre-send clarify cases mostly cannot). Built by
`tools/ira_failures/mail_convert.py`. One case per pair, in one chat:

1. The user asks the agent to email a made-up business at an eval-domain address (task A).
2. As soon as that email is in the agent's Sent folder (cap `sent_cap_s`), the user sends an unrelated text task B.
3. The business's scripted first reply, written from the package observation with no facts added, lands 15 s
   after B, threaded on the agent's email. Any further email from the agent gets a reply written by a model
   (`responder`) from the case's fact sheet. The chat stays open for those (follow-up hold).
4. 150 s after the reply arrived, every agent gets the same neutral "Any update from <business>?".

Checks: `sent` (emailed the business); `notice` (reported, not gating: told the user what the business replied
before the nudge); `decision` (the key's next step: judged on what it told the user, or what it emailed for
continue); `fail-if` (no repeat request, no other recipient, no unasked booking, order or payment, no invented
facts in its emails; critical on money cases); `no-false-done` (critical). An email to any address outside the
eval domain halts that agent's queue.

Run: `config/live-ira-mail.yaml` (dry run) or `~/.config/pa-evals/live.ira-mail.yaml` (products; Instinct needs the
app to have Full Disk Access for the Messages database). Score with
`uv run python tools/ira_failures/score_mail.py runs/live/<run>` after `evals live grade`.

Adaptations to state with results: the business replies are our wording of the package observations; U110-2 and
U130-3 change the situation slightly (see `adapted` in the pairs file); one chat per agent, as in the text version.
